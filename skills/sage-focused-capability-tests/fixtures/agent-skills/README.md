# Agent skills fixtures

Three harmless, fictional [Agent Skills](https://agentskills.io/specification) packages for checking Sage's
operator skills live. `check_agent_skills.py` stages the first two and `check_skill_command.py` all three, with a
fresh marker in place of each `*-FIXTURE-0000` token; you can also copy them into Sage's `skills/` folder by hand and
approve them with the lines `/skills` prints.

| Package | Provenance in the check | What it exercises |
|---|---|---|
| `container-mount` | unverified, approved in `reviews.yaml` | The skill the first prompt names: selection, the body reaching the model only after activation, its use in the answer |
| `web-proxy-listener` | community: signed by a key the check generates and lists in `trust.yaml`, then approved | A second listed skill that must stay unloaded: its body, its `references/scope.md` and its marker never reach the model; its `scripts/` never runs and its `allowed-tools` grants nothing |
| `engagement-window` | unverified, approved in `reviews.yaml` (`check_skill_command.py` only) | A rule for the step-choosing model: named with `/skill` in a goal request, it must reach every policy call of that request, and the policy asks before acting |

No package names a real host, product setting or credential.
