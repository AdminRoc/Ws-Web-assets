"""Request the bounded Item publisher once after a verified Assets commit."""
import json
import os
from pathlib import Path
import sys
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


def dispatch_followups(token, summary):
    workflow = "sync-item-kv.yml"
    try:
        status = dispatch(workflow, None, token, monotonic_deadline(30))
        line = f"{workflow} dispatch accepted http={status}"
        failed = False
    except ReadFailure as error:
        line = (f"{workflow} dispatch unconfirmed: {error}. Inspect run history before retry. "
                "Periodic sync can reconcile the committed Assets release.")
        failed = True
    print(line)
    with summary.open("a", encoding="utf-8") as stream:
        print("- " + line, file=stream)
    return int(failed)


if __name__ == "__main__":
    sys.exit(dispatch_followups(os.environ["GH_TOKEN"], Path(os.environ["GITHUB_STEP_SUMMARY"])))
