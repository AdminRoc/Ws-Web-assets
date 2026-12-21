# Ws-Web-assets

**Versioned Warframe reference data and imagery for community tools.**

Ws-Web-assets is the public reference-data repository maintained by Warframe Speed. It gives players, guide authors, and application developers access to the versioned records behind item search, drop-source lookup, localized display, and imagery. A guide can cite a particular acquisition record, a search tool can resolve an item by its source identifier, and a maintainer can reproduce a reported lookup against the release the reader actually used.

Making these artifacts independently accessible is the project's contribution to the Warframe community. Consumers can inspect the input to a feature, verify a proposed correction, and reuse the data without depending on a Warframe Speed page or reproducing its upstream collection process.

## Artifact catalogue

| Artifact | Function |
| --- | --- |
| [Item release descriptor](data/item/item-release.json) | Enumerates the release members with repository-relative paths, byte lengths, and SHA-256 digests. |
| [Market item catalogue](data/item/wm-items.json) | Supplies Warframe Market item identities and catalogue metadata. |
| [Acquisition index](data/item/drops-index.json) | Organizes item acquisition records for drop-source lookup. |
| [Chinese item-name dictionary](data/item/item-names-zh.json) | Supplies localized display names for the corresponding item records. |
| [Pinyin map](data/item/pinyin-map.json) | Supplies romanization data for search. |
| [Icon manifest](manifest.json) | Maps exact English item names to images stored under `icons/`. |
| [EELog runtime release](data/eelog-runtime-release.json) | Identifies the release members used by EELog's runtime data loader. |

The [item artifact contract](item-artifact-contract.json) declares the items that belong to a complete release. The [runtime data contract](runtime-data-contract.json) separately defines the provenance and publication boundary for shared runtime datasets, including localization and Chinese world-state node mappings. Schema version 1 retains the historical `source_repository` value as a compatibility identifier. The artifact declarations identify Ws-Web-assets as the publication owner.

## Identity and lookup

Use the identifiers declared by the dataset that supplies the record. Item identity, localized display text, and image-manifest keys serve different purposes. In particular, the icon manifest uses exact English names, including variant or quantity qualifiers when present. Resolve an image through the manifest rather than deriving a path from an item name, a market slug, or a localized label. An absent key indicates that the manifest supplies no mapping for that name.

Keep catalogues and dependent indexes on the same revision. An item display name can change independently of an upstream identifier, while an acquisition record can change when Digital Extremes revises the drop tables. Persisting the originating artifact, record identifier, and source commit makes those changes traceable.

## Consume and verify a release

Select a full Git commit SHA and retrieve the item release descriptor at that revision. Resolve every member from the repository root at the same SHA. Verify the declared byte length and SHA-256 digest before ingesting a file, and retain the source revision with any derived dataset.

```text
https://raw.githubusercontent.com/AdminRoc/Ws-Web-assets/<commit-sha>/data/item/item-release.json
```

For example, the descriptor's `wm-items` entry identifies the item catalogue. The following local check verifies that catalogue against its descriptor and prints the verified relative path. Run it from the root of the same checkout.

```python
import hashlib
import json
from pathlib import Path

release = json.loads(Path("data/item/item-release.json").read_bytes())
member = release["artifacts"]["wm-items"]
payload = Path(member["path"]).read_bytes()
if len(payload) != member["bytes"] or hashlib.sha256(payload).hexdigest() != member["sha256"]:
    raise ValueError(f"Release integrity check failed for {member['path']}")
print(member["path"])
```

For an image served through jsDelivr, append the manifest value to `https://cdn.jsdelivr.net/gh/AdminRoc/Ws-Web-assets@<commit-sha>/`. Use the same commit for the manifest request and the image request. The digest in a release descriptor checks a file against that descriptor's expected bytes. The Git revision identifies the version being verified.

## Publication and stewardship

The [item build](.github/workflows/build-wm-data.yml) generates and validates the contracted artifacts. The [item publication workflow](.github/workflows/sync-item-kv.yml) verifies the committed release before updating the application delivery snapshot. [Runtime publication](.github/workflows/publish-runtime-data.yml) follows its own artifact contract.

After an Item slot switch the publisher waits for the three-minute protection interval and checks the active pointer and remote branch again. Only an explicit cooldown on a shard can allow a single guarded retry after readback. An ambiguous conflict stops publication. The final pointer write is never replayed.

The [delivery audit](.github/workflows/audit-data-delivery.yml) is read-only. A recent mismatch starts a bounded recheck of the relevant publisher attempts, live snapshot and Git tree. An in-flight run alone cannot clear a mismatch. Unresolved drift, missing evidence, timeouts and failed attempts fail the audit. A publish-only run cannot refresh the capture timestamp.

Long-term maintenance prioritizes stable identifiers, verifiable localization, and continuity of published image mappings. An updated release should preserve unrelated records and previously verified images. A correction belongs in the producer or the relevant reviewed source so that it survives regeneration.

When reporting a correction, supply the commit, artifact path, record identifier or exact English image key, and a source that supports the replacement. For a localization correction, include the corresponding original-language record and authoritative localized text. For an image correction, include the intended item or variant and the source image. These details let maintainers evaluate the change without introducing ambiguous aliases or breaking downstream lookups.

### Snapshot transport alerts

A single recovered transport error leaves a warning. Two errors during a single audit
(including across sites) or another incident in either of the previous two completed
automatic audits fail the check even if the bytes eventually verify. The marker step
records the first attempt in Actions without storing payloads. A failed older comparison
without a marker leaves recurrence unknown and blocks a clean result on a new incident.
Unrecovered reads and integrity failures always block delivery acceptance. Existing
read budgets, production schedules and the single-open-issue notification policy apply.
