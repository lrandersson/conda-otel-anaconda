# Changes from the baseline payload

The contents of this document is currently dependent on the status of https://github.com/lrandersson/conda-otel/pull/7, therefore it might not be accurate at the time of reading this.

This document contains a proposal of what to do in addition to what is already in the baseline payload from `conda-otel`. This includes adding and modifying certain fields.

## Resource

| Action | Exported fields | Value or source |
| --- | --- | --- |
| Add | `service.name`, `service.version` | Provider name and version |
| Add | `parameters` | `"{}"` |
| Add | `conda.ci_detected` | `"true"` or `"false"` using CAT's `CI` parsing |
| Add | `installer.name`, `installer.platform`, `installer.version` | Valid `.installer.info` in the Conda root prefix |

## Events

| Action | Applies to | Baseline name | Exported name | Value for additions |
| --- | --- | --- | --- | --- |
| Rename event | Packages not found | `*.packages_not_found` | `*.pnfe` | |
| Rename field | Where present | `requested_packages` | `requested.packages` | |
| Rename field | Where present | `resolved_packages` | `resolved.packages` | |
| Rename field | Where present | `missing_packages` | `exception.missing_specs` | |
| Rename field | Where present | `exception_name` | `exception.name` | |
| Rename field | `install`, `create` | `channels` | `install.channels` | |
| Rename field | `install`, `create` | `channel_priority` | `install.channel_priority` | |
| Rename field | `search` | `channels` | `search.channels` | |
| Add field | All events | | `log.event.name` | Exported event name |
| Add field | All events | | `event.schema_version` | Provider signal version |

Search exports omit channel priority, raw queries, and result lists.
