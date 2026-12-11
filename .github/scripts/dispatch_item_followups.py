"""Dispatch each existing follow-up once after a proven Ws-Web push."""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from github_read import ReadFailure, http_failure, monotonic_deadline, transport_failure, within


class RejectDispatchRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


urlopen = build_opener(RejectDispatchRedirects()).open


def dispatch(workflow, inputs, token, deadline):
    url = f"https://api.github.com/repos/AdminRoc/Ws-Web-assets/actions/workflows/{workflow}/dispatches"
    body = {"ref": "main"}
    if inputs:
        body["inputs"] = inputs
    request = Request(url, data=json.dumps(body).encode("utf-8"), method="POST", headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "WFSpeed-item-publication",
    })
    try:
        with urlopen(request, timeout=within(deadline, 25)) as response:
            return response.status
    except HTTPError as error:
        with error:
            raise http_failure(error) from None
    except (OSError, HTTPException) as error:
        raise transport_failure(error) from None


def dispatch_followups(inputs, token, summary):
    deadline = monotonic_deadline(80)
    failed = False
    next_request_at = 0
    for workflow, fields in (("sync-item-kv.yml", None), ("verify-public-item-release.yml", inputs)):
        started = time.monotonic()
        delay = max(0, next_request_at - started)
        if delay and started + delay + 5 >= deadline:
            line = f"{workflow} pending: GitHub retry time exceeds the dispatch budget."
            failed = True
        else:
            if delay:
                time.sleep(delay)
            try:
                status = dispatch(workflow, fields, token, deadline)
            except ReadFailure as error:
                line = f"{workflow} dispatch unconfirmed: {error} elapsed={time.monotonic() - started:.1f}s."
                next_request_at = time.monotonic() + error.delay
                failed = True
            else:
                line = f"{workflow} dispatch accepted http={status} elapsed={time.monotonic() - started:.1f}s."
        print(line, flush=True)
        with summary.open("a", encoding="utf-8") as stream:
            stream.write(f"- {line}\n")
    if failed:
        with summary.open("a", encoding="utf-8") as stream:
            stream.write("Check run history before another dispatch. The periodic mirror can reconcile its data. The read-only verifier accepts the source receipt above.\n")
    return int(failed)


def main():
    parser = argparse.ArgumentParser()
    for name in ("source_sha", "wm_sha256", "wm_bytes", "drops_sha256", "drops_bytes"):
        parser.add_argument(name)
    inputs = vars(parser.parse_args())
    if not re.fullmatch(r"[0-9a-f]{40}", inputs["source_sha"]) or any(
        not re.fullmatch(r"[0-9a-f]{64}", inputs[f"{name}_sha256"]) or
        not re.fullmatch(r"[1-9][0-9]{0,10}", inputs[f"{name}_bytes"])
        for name in ("wm", "drops")
    ):
        raise SystemExit("Missing or invalid committed item source receipt")
    token = os.environ.get("GH_TOKEN")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if not token or not summary:
        raise SystemExit("The item dispatch credential or receipt summary is unavailable")
    return dispatch_followups(inputs, token, Path(summary))


if __name__ == "__main__":
    sys.exit(main())
