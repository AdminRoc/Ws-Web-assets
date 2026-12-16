"""Read-only receipt for the active release after an upstream or producer failure."""
import argparse
import os

import publish_item_release_pointer as pub


def verify_serving(expected=None):
    active, payloads = pub.read_active_release()
    if not {"wm-items.json", "drops-index.json"} <= payloads.keys():
        raise SystemExit("Missing catalog or drops in the active Assets release")
    if expected is not None and pub.immutable_identity(active) != pub.immutable_identity(expected):
        raise SystemExit("Active pointer does not match the committed Assets release")
    pub.verify_current_snapshot(active, payloads)
    return (f"Verified Item delivery at Git {active['assets_revision']}, generation {active['generation']}, "
            f"slot {active['snapshot']['slot']}, {len(payloads)} files verified against pinned Assets.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--require-current", action="store_true")
    strict = parser.parse_args().require_current
    title = "Check current Assets release" if strict else "Producer failed. Check retained release"
    expected = pub.read_json(pub.ROOT / pub.RELEASE_PATH) if strict else None
    receipt = verify_serving(expected)
    print(receipt)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        summary.write(f"### {title}\n\n{receipt}\n\nDelivery verification does not establish data freshness.\n")


if __name__ == "__main__":
    main()
