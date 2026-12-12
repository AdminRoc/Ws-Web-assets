"""Read-only receipt for the active release after an upstream or producer failure."""
import os

import publish_item_release_pointer as pub
import verify_main_site_item_release as site


def verify_serving():
    active, payloads = pub.read_active_release()
    expected = {name: (pub.sha(payloads[name]), len(payloads[name])) for name in site.ARTIFACTS}
    if site.check_once(expected, deadline=site.monotonic_deadline(70)):
        raise SystemExit("Main-site Item pair not verified against the active Git release")
    pub.verify_current_snapshot(active, payloads)
    return (f"Verified Item delivery at Git {active['assets_revision']}, generation {active['generation']}, "
            f"slot {active['snapshot']['slot']}, {len(payloads)} files and both main-site artifacts.")


def main():
    title = "Producer failed. Read-only check of the currently served release."
    receipt = verify_serving()
    print(receipt)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        summary.write(f"### {title}\n\n{receipt}\n\nDelivery verification does not establish data freshness.\n")


if __name__ == "__main__":
    main()
