# HACS default list checklist

Requirements for inclusion in the [HACS default list](https://hacs.xyz/docs/publish/include/) (a pull request to `hacs/default`, file `integration`), checked against this repository. Status as of the 0.27.0 release plus the 0.28 changes and the ZIP release setup. Back to the [README](../README.md).

| Requirement | Met | Notes |
|---|---|---|
| Public repository on GitHub | yes | |
| Can be added as a custom repository | yes | The documented install path. |
| HACS action passes with no errors and no ignores | yes, after this change | `ignore: brands` is removed from `.github/workflows/validate.yml`. The brand check looks for `custom_components/pvvx_ota/brand/icon.png` in the repository, which exists; it checks only that the file exists. Confirm with a green run on GitHub after the next push. |
| Hassfest passes | yes | Job `hassfest` in the same workflow. |
| A full GitHub release (not only a tag) after the actions pass | yes | 0.27.0 is a release; create a new one after the workflow runs green without the ignore. |
| Brand: `brand/icon.png` in the integration folder | yes | `icon.png` and `icon@2x.png`. |
| Domain does not clash with a core integration | yes | `pvvx_ota` |
| `manifest.json` valid, with domain, name, version, documentation, issue_tracker, codeowners | yes | All present. |
| `hacs.json` has at least `name` | yes | Also `homeassistant`, `render_readme`, `zip_release`, `filename` and `hide_default_branch`. |
| Every release from the ZIP setup on has the asset `hacs.json` names | by process | The release workflow creates a draft with `pvvx_ota.zip` ([release checklist](release-checklist.md)). The HACS action does not check release assets. |
| Repository not archived | yes | |
| At least one release | yes | |
| License recognised by GitHub and OSI approved | yes | MIT. |
| Issues enabled | yes | |
| Repository description set | yes, but wrong | The current text still says PIN-protected sensors are supported; see below. |
| Topics set | yes | `bluetooth`, `esphome`, `hacs`, `hacs-integration`, `home-assistant`, `home-assistant-integration`, `homeassistant`, `ota`, `pvvx` |
| Submitted by the owner (not from an organization account) | yes | The repository belongs to a personal account. |
| One integration per repository | yes | |
| README present | yes | Rendered in HACS (`render_readme`). |
| Not an alpha/beta test of, or override for, a core integration | yes | |
| Entry added alphabetically in `hacs/default`, branch from `master` of the fork | to do | At submission time. Reviews can take months. |

## Proposed changes to the GitHub settings

Not made by the repository change; for the maintainer to apply.

Description (current: "... including PIN-protected sensors"), proposed:

> Home Assistant integration: firmware updates and settings for pvvx ATC_MiThermometer sensors over ESPHome Bluetooth proxies (PIN sensors: experimental)

Topics: the current set is fine. Optional additions: `bluetooth-low-energy`, `thermometer`, `atc-mithermometer`.

## Gaps

* The repository description contradicts the README (supported: sensors without a PIN; PIN sensors only experimental).
* No run of the HACS action without the ignore has been seen yet; it needs a push to GitHub.
* No release with `pvvx_ota.zip` exists yet; the first one shows that the draft job and the install from the ZIP work.
